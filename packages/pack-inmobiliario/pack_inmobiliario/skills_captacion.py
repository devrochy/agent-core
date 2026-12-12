"""Habilidad de captación de propietarios (HU-INMO-18, design.md «Acciones»).

Tres herramientas sobre el borrador del propietario (`captacion_chat.py`): iniciar, actualizar y enviar. El flujo
(operación → ubicación → datos → fotos → autorización → resumen) lo gobierna el procedimiento `captar_inmueble`
(HU-INMO-29); aquí solo están las acciones y lo que cada una le dice al modelo sobre su estado.

Aprobar o rechazar la captación, publicar el inmueble y el precio final son del asesor en el panel: el asistente no los ve.
"""

from __future__ import annotations

from typing import Any, ClassVar

from core.mcp.types import BaseSkill, MCPTool, ToolContext
from pack_inmobiliario import captacion_chat, cercanias

TOOL_INICIAR = "inmo_iniciar_captacion"
TOOL_ACTUALIZAR = "inmo_actualizar_captacion"
TOOL_ENVIAR = "inmo_enviar_captacion"


async def iniciar(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    return await captacion_chat.iniciar(context, await cercanias.cargar_config(None))


async def actualizar(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    config = await cercanias.cargar_config(None)
    datos = arguments.get("datos")
    return await captacion_chat.actualizar(
        context,
        config,
        datos if isinstance(datos, dict) else {},
        usar_ubicacion_confirmada=arguments.get("usar_ubicacion_confirmada") is True,
        agregar_fotos_recibidas=arguments.get("agregar_fotos_recibidas") is True,
    )


async def enviar(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    return await captacion_chat.enviar(context, await cercanias.cargar_config(None))


async def simular(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    """Prueba del panel: no se crea borrador, no se copian fotos, no se pide autorización ni se avisa a ningún asesor."""
    return {"estado": "simulado", "mensaje": "Captación simulada: en la prueba no se guarda ni se envía nada."}


_PROPIEDADES_DATOS = {
    "operacion": {"type": "string", "enum": list(captacion_chat.OPERACIONES)},
    "tipo": {"type": "string", "description": "Tipo de inmueble (apartamento, casa, local…)."},
    "precio_venta": {"type": "number", "description": "Precio de venta esperado, en la moneda del negocio."},
    "canon_mensual": {"type": "number", "description": "Canon mensual de arriendo esperado."},
    "valor_administracion": {"type": "number", "description": "Cuota de administración mensual."},
    "habitaciones": {"type": "integer"},
    "banos": {"type": "number"},
    "area_construida_m2": {"type": "number"},
    "area_privada_m2": {"type": "number"},
    "estrato": {"type": "integer"},
    "parqueaderos": {"type": "integer"},
    "piso": {"type": "integer"},
    "antiguedad_anios": {"type": "integer"},
    "caracteristicas": {"type": "array", "items": {"type": "string"}, "description": "Comodidades del vocabulario del negocio."},
    "titulo": {"type": "string"},
    "descripcion": {"type": "string"},
    "direccion": {"type": "string", "description": "Dirección tal como la dijo el propietario (solo la ve el asesor)."},
}


class CaptacionSkill(BaseSkill):
    name = "inmo_captacion"
    description = "Capta el inmueble de un propietario por conversación y lo deja listo para que el asesor lo valide."
    keywords: ClassVar[list[str]] = []

    def get_tools(self) -> list[MCPTool]:
        return [
            MCPTool(
                name=TOOL_INICIAR,
                description=(
                    "Abre la captación del propietario que quiere publicar su inmueble (venta o arriendo). Si ya tiene un borrador "
                    "lo devuelve, así que puedes llamarla otra vez sin riesgo. Devuelve lo que ya hay y lo que falta."
                ),
                parameters={"type": "object", "properties": {}},
                handler=iniciar,
                side_effects=True,
                simular=simular,
                side_effect="write",
                always_available=False,
            ),
            MCPTool(
                name=TOOL_ACTUALIZAR,
                description=(
                    "Guarda en el borrador los datos que el propietario dicta (solo los que dijo, nunca inventes). "
                    "`usar_ubicacion_confirmada` en true toma el lugar que él ya confirmó con inmo_resolver_ubicacion; "
                    "`agregar_fotos_recibidas` en true copia las fotos que mandó en esta conversación. Nunca pases "
                    "coordenadas ni archivos. Devuelve lo que falta y los campos que no se aceptaron."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "datos": {"type": "object", "properties": _PROPIEDADES_DATOS},
                        "usar_ubicacion_confirmada": {"type": "boolean"},
                        "agregar_fotos_recibidas": {"type": "boolean"},
                    },
                },
                handler=actualizar,
                side_effects=True,
                simular=simular,
                side_effect="write",
                always_available=False,
            ),
            MCPTool(
                name=TOOL_ENVIAR,
                description=(
                    "Envía la captación al asesor, SOLO cuando el propietario revisó el resumen y confirmó. El servidor "
                    "comprueba que esté completa y que el propietario haya autorizado el tratamiento de sus datos; si falta "
                    "algo no envía y dice qué. Repetirla no envía dos veces. No prometas aprobación, plazos ni precios."
                ),
                parameters={"type": "object", "properties": {}},
                handler=enviar,
                side_effects=True,
                simular=simular,
                sensible=True,  # el propietario toca Confirmar antes de que corra
                side_effect="write",
                always_available=False,
            ),
        ]
