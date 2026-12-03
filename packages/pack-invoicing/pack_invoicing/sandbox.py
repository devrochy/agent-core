"""Simuladores de Facturación para la prueba del panel (HU-ARCH-14, HU-FAC-04).

Ninguna función de este módulo escribe en las tablas del pack ni toca contadores: el playground no puede cambiar el
estado de una factura real ni gastar el tope de reenvíos. Devuelven el mismo contrato que las tools, con datos ficticios.
"""

from __future__ import annotations

from typing import Any

from core.mcp.types import ToolContext

_CAMPOS = ("tipo_documento", "documento", "nombre", "correo")


async def simular_registrar(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    if arguments.get("consumidor_final") is True:
        return {"registrado": True, "consumidor_final": True, "completos": True}
    faltan = [c for c in _CAMPOS if not arguments.get(c)]
    if faltan:
        return {"registrado": True, "completos": False, "faltan": faltan}
    return {"registrado": True, "completos": True, "emision": "en_revision_del_negocio"}


async def simular_reenviar(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    enlace = "https://prueba.invalid/factura-de-prueba"
    return {
        "enlace_nuevo": True,
        "documento": "documento de prueba",
        "vence_en_horas": 24,
        "_safe_append": f"📄 Aquí está tu documento de prueba: {enlace}\nEl enlace vence en 24 horas. (simulado)",
    }
