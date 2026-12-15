"""Procedimientos del asistente personal y el resumen de su confirmación (HU-PERS-06).

Los JSON viven en `packages/pack-personal/procedures/`. El resumen que la persona confirma lo arma el pack con los
datos YA validados por `reglas.py` (la fecha, el monto con la moneda del negocio), nunca con el texto del modelo.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import Any

from core.mcp.types import DatoDeResumen, ToolContext
from core.shared.tiempo_negocio import hoy_del_negocio
from pack_personal import reglas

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
    except reglas.ReglaError:
        return None
    return await _lineas(d.titulo, d.fecha.isoformat(), d.monto, d.recurrencia, d.aviso_dias_antes)


async def resumen_de_cambiar(args: dict[str, Any], ctx: ToolContext) -> list[DatoDeResumen] | None:
    """Los cambios que la persona confirma con `pers_cambiar_recordatorio`: solo lo que cambia."""
    from pack_personal.skills import PersonalSkill

    try:
        cambios = PersonalSkill._cambios(args, hoy=await hoy_del_negocio())
    except reglas.ReglaError:
        return None
    if not cambios:
        return None
    lineas: list[DatoDeResumen] = []
    if "titulo" in cambios:
        lineas.append(DatoDeResumen("titulo", cambios["titulo"]))
    if "fecha" in cambios:
        lineas.append(DatoDeResumen("fecha", cambios["fecha"].isoformat()))
    if cambios.get("monto") is not None:
        lineas.append(DatoDeResumen("monto", float(cambios["monto"]), es_monto=True))
    if "recurrencia" in cambios:
        lineas.append(DatoDeResumen("recurrencia", ROTULO_RECURRENCIA[cambios["recurrencia"]]))
    if "aviso_dias_antes" in cambios:
        lineas.append(DatoDeResumen("aviso_dias_antes", cambios["aviso_dias_antes"]))
    return lineas


async def _lineas(
    titulo: str, fecha: str, monto: Any, recurrencia: str, aviso: int
) -> list[DatoDeResumen]:
    lineas = [DatoDeResumen("titulo", titulo), DatoDeResumen("fecha", fecha)]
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
    host.register_procedures(de_pack.cargar(plugin_id))
    host.register_rotulos(rotulos_de_datos())


@cache
def rotulos_de_datos() -> Mapping[str, str]:
    """Rótulos humanos de los datos del procedimiento (dato del pack, no código)."""
    crudo = json.loads(
        (Path(__file__).resolve().parent / "rotulos_de_datos.json").read_text(encoding="utf-8")
    )
    return MappingProxyType({str(k): str(v) for k, v in crudo.items()})


__all__ = ["registrar", "resumen_de_cambiar", "resumen_de_crear"]
