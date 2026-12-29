"""Procedimientos del asistente personal y el resumen de su confirmación (HU-PERS-06).

Los JSON viven en `packages/pack-personal/procedures/`. El resumen que la persona confirma lo arma el pack con los
datos YA validados por `reglas.py` (la fecha, el monto con la moneda del negocio), nunca con el texto del modelo.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, time
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import Any

from core.mcp.types import DatoDeResumen, ToolContext
from core.shared.tiempo_negocio import hoy_del_negocio, zona_del_negocio
from pack_personal import avisado, reglas, sandbox

ROTULO_RECURRENCIA = {
    "ninguna": "Una sola vez",
    "semanal": "Cada semana",
    "mensual": "Cada mes",
    "anual": "Cada año",
}


async def resumen_de_crear(args: dict[str, Any], ctx: ToolContext) -> list[DatoDeResumen] | None:
    """Lo que la persona confirma con `pers_crear_recordatorio`. None (el kernel manda el texto fijo, sin botón) si los
    datos no pasan las reglas."""
    try:
        d = reglas.validar(args, hoy=await hoy_del_negocio())
        if d.recurrencia == "ninguna":
            avisado.al_programar(
                d.fecha, d.hora, d.aviso_dias_antes, d.recurrencia,
                zona=await zona_del_negocio(), ahora=datetime.now(UTC),
            )
    except reglas.ReglaError:
        return None
    return await _lineas(d.titulo, d.fecha.isoformat(), d.hora, d.monto, d.recurrencia, d.aviso_dias_antes)


async def resumen_de_cambiar(args: dict[str, Any], ctx: ToolContext) -> list[DatoDeResumen] | None:
    """Qué recordatorio se cambia y los cambios, leídos de la base (o del sandbox) y de las reglas (no del texto del modelo): la
    persona confirma «Pagar la tarjeta» y la fecha nueva, no una fecha suelta."""
    from pack_personal.skills import PersonalSkill

    try:
        cambios = PersonalSkill._cambios(args, hoy=await hoy_del_negocio())
    except reglas.ReglaError:
        return None
    if not cambios:
        return None
    actual = await _recordatorio_vigente(args, ctx)
    if actual is None:
        return None
    lineas: list[DatoDeResumen] = [DatoDeResumen("titulo", actual.titulo)]
    if "titulo" in cambios:
        lineas[0] = DatoDeResumen("titulo", f"{actual.titulo} → {cambios['titulo']}")
    if "fecha" in cambios:
        lineas.append(DatoDeResumen("fecha", f"{actual.fecha.isoformat()} → {cambios['fecha'].isoformat()}"))
    if "hora" in cambios:
        lineas.append(DatoDeResumen("hora", f"{actual.hora:%H:%M} → {cambios['hora']:%H:%M}"))
    if cambios.get("monto") is not None:
        lineas.append(DatoDeResumen("monto", float(cambios["monto"]), es_monto=True))
    if "recurrencia" in cambios:
        lineas.append(DatoDeResumen("recurrencia", ROTULO_RECURRENCIA[cambios["recurrencia"]]))
    if "aviso_dias_antes" in cambios:
        lineas.append(DatoDeResumen("aviso_dias_antes", cambios["aviso_dias_antes"]))
    return lineas


async def _recordatorio_vigente(args: dict[str, Any], ctx: ToolContext) -> Any:
    """El recordatorio vigente de ESTE asistente que pide `args["recordatorio_id"]`, o None. En la prueba del panel
    los recordatorios viven en el sandbox (el mismo del que los simuladores leen): la tabla real no se consulta."""
    from sqlalchemy import select

    from core.db.session import get_session
    from core.shared.tenant import get_current_tenant_id
    from pack_personal.models import Recordatorio
    from pack_personal.skills import _id

    if ctx.sandbox is not None:
        return await sandbox.vigente(ctx, str(args.get("recordatorio_id") or ""))
    rid, tenant_id = _id(args.get("recordatorio_id")), get_current_tenant_id()
    if rid is None or tenant_id is None or ctx.agent_id is None:
        return None
    async with get_session() as session:
        return (
            await session.execute(
                select(Recordatorio).where(
                    Recordatorio.tenant_id == tenant_id,
                    Recordatorio.agent_id == ctx.agent_id,
                    Recordatorio.id == rid,
                    Recordatorio.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()


async def resumen_de_cancelar(args: dict[str, Any], ctx: ToolContext) -> list[DatoDeResumen] | None:
    """Qué recordatorio se cancela, leído de la base o del sandbox (no del texto del modelo). None si no es un recordatorio vigente
    de este asistente: el kernel manda el texto fijo, sin botón."""
    fila = await _recordatorio_vigente(args, ctx)
    if fila is None:
        return None
    lineas = [DatoDeResumen("titulo", fila.titulo), DatoDeResumen("fecha", fila.fecha.isoformat())]
    if fila.monto is not None:
        lineas.append(DatoDeResumen("monto", float(fila.monto), es_monto=True))
    return lineas


async def _lineas(
    titulo: str, fecha: str, hora: time, monto: Any, recurrencia: str, aviso: int
) -> list[DatoDeResumen]:
    lineas = [
        DatoDeResumen("titulo", titulo),
        DatoDeResumen("fecha", fecha),
        DatoDeResumen("hora", hora.strftime("%H:%M")),
    ]
    if monto is not None:
        lineas.append(DatoDeResumen("monto", float(monto), es_monto=True))
    lineas.append(DatoDeResumen("recurrencia", ROTULO_RECURRENCIA[recurrencia]))
    if aviso:
        lineas.append(DatoDeResumen("aviso_dias_antes", aviso))
    return lineas


def registrar(host: Any, plugin_id: str) -> None:
    """Publica los procedimientos, los resúmenes de confirmación y los rótulos (lo llama `on_activate`)."""
    from core.kernel.procedures import de_pack

    host.register_resumen("pers_crear_recordatorio", resumen_de_crear)
    host.register_resumen("pers_cambiar_recordatorio", resumen_de_cambiar)
    host.register_resumen("pers_cancelar_recordatorio", resumen_de_cancelar)
    host.register_procedures(de_pack.cargar(plugin_id))
    host.register_rotulos(rotulos_de_datos())


@cache
def rotulos_de_datos() -> Mapping[str, str]:
    """Rótulos humanos de los datos del procedimiento (dato del pack, no código)."""
    crudo = json.loads(
        (Path(__file__).resolve().parent / "rotulos_de_datos.json").read_text(encoding="utf-8")
    )
    return MappingProxyType({str(k): str(v) for k, v in crudo.items()})


__all__ = ["registrar", "resumen_de_cambiar", "resumen_de_cancelar", "resumen_de_crear"]
