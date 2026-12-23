"""Habilidad de visitas con el asesor del inmueble (HU-INMO-19, design.md «Acciones del pack»).

Cuatro herramientas sobre `visitas.py`: horarios libres del asesor del inmueble, agendar, reprogramar y cancelar. La visita es
una etapa de la búsqueda (`buscar_inmuebles`) o un procedimiento propio (HU-INMO-27); aquí solo están las acciones. Agendar,
reprogramar y cancelar son `sensible`: el cliente confirma antes de que corran (botón cuando exista HU-AOS-09).

Ningún argumento es un id: `indice` es el número del inmueble en la lista que ve el cliente, `visita` el de una de SUS visitas y
`horario` el número de uno de los horarios que el servidor ofreció.
"""

from __future__ import annotations

from typing import Any, ClassVar

from core.mcp.types import BaseSkill, MCPTool, ToolContext
from core.scheduling import (
    RESPALDA_AGENDA,
    RESPALDA_AGENDADA,
    RESPALDA_CANCELADA,
    RESPALDA_DISPONIBILIDAD,
    RESPALDA_REAGENDADA,
)
from pack_inmobiliario import eleccion_visita, pregunta_visita, seguimiento, visitas
from pack_inmobiliario.config import config_del_negocio

TOOL_DISPONIBILIDAD = "inmo_disponibilidad_visita"
TOOL_AGENDAR = "inmo_agendar_visita"
TOOL_REPROGRAMAR = "inmo_reprogramar_visita"
TOOL_CANCELAR = "inmo_cancelar_visita"
TOOL_ENCUESTA = "inmo_registrar_encuesta"


async def disponibilidad(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    return await visitas.disponibilidad(arguments, context, await config_del_negocio())


async def agendar(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    return await visitas.agendar(arguments, context, await config_del_negocio())


async def reprogramar(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    return await visitas.reprogramar(arguments, context, await config_del_negocio())


async def cancelar(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    return await visitas.cancelar(arguments, context, await config_del_negocio())


async def encuesta(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    return await seguimiento.registrar_encuesta(arguments, context, await config_del_negocio())


async def simular(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    """Prueba del panel: no se consulta ni se escribe la agenda de ningún asesor ni se crea ninguna visita."""
    return {
        "estado": "simulado",
        "mensaje": "Visita simulada: en la prueba no se agenda ni se toca la agenda de nadie.",
    }


def _simular_y_respaldar(*respalda: str) -> Any:
    """La misma simulación, pero el control de citas acepta que el agente cuente el cierre como lo haría de verdad."""

    async def simulador(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        return {**await simular(arguments, context), RESPALDA_AGENDA: list(respalda)}

    return simulador


async def simular_disponibilidad(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    return await visitas.disponibilidad_simulada(arguments, context, await config_del_negocio())


def _sin_direccion(resultado: dict[str, Any]) -> dict[str, Any]:
    """Lo que queda en `audit_log` (solo inserción, que `suprimir_titular` no toca): sin el texto del servidor, que lleva la
    dirección exacta del inmueble."""
    return {k: v for k, v in resultado.items() if k != "_safe_append"}


_NUMERO_HORARIO = {
    "type": "integer",
    "description": "El número del horario en la lista que le ofreciste al cliente (1 es el primero). Nunca una hora.",
}
_PERDIDA = {
    "type": "boolean",
    "description": (
        "true SOLO si el cliente responde que quiere reprogramar la visita a la que no pudo asistir (se le ofreció una sola vez). "
        "En ese caso no mandes `indice`: el servidor sabe cuál inmueble es."
    ),
}
_NUMERO_VISITA = {
    "type": "integer",
    "description": "El número de la visita del cliente (solo si tiene varias; si tiene una, omítelo).",
}


class VisitasSkill(BaseSkill):
    name = "inmo_visitas"
    description = "Agenda, reprograma y cancela la visita de un cliente a un inmueble, en la agenda del asesor que lo lleva."
    keywords: ClassVar[list[str]] = []

    def get_tools(self) -> list[MCPTool]:
        return [
            MCPTool(
                name=TOOL_DISPONIBILIDAD,
                description=(
                    "Lista los horarios LIBRES de la agenda del asesor que lleva un inmueble que ya le mostraste al cliente (por su "
                    "número), o, con `visita`, los horarios para mover una visita que el cliente ya tiene. Úsala cuando quiera "
                    "visitar un inmueble, pregunte «¿cuándo lo puedo ver?» o quiera cambiar la hora. Solo se ofrecen horarios de "
                    "esta lista; nunca propongas una hora por tu cuenta. `desde` y `hasta` (fechas AAAA-MM-DD) acotan el día que "
                    "pidió, por ejemplo «el sábado»."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "indice": {
                            "type": "integer",
                            "description": "El número del inmueble en la lista que ve el cliente.",
                        },
                        "visita": _NUMERO_VISITA,
                        "perdida": _PERDIDA,
                        "desde": {
                            "type": "string",
                            "description": "Primer día que le sirve, AAAA-MM-DD (opcional).",
                        },
                        "hasta": {
                            "type": "string",
                            "description": "Último día que le sirve, AAAA-MM-DD (opcional).",
                        },
                    },
                },
                handler=disponibilidad,
                side_effects=True,
                simular=simular_disponibilidad,
                # Guarda en Redis los horarios que ofrece y manda la lista al cliente; no toca la agenda.
                side_effect="write",
                always_available=False,
            ),
            MCPTool(
                name=TOOL_AGENDAR,
                description=(
                    "Agenda la visita a un inmueble que le mostraste al cliente, en uno de los horarios que le ofreciste con "
                    "`inmo_disponibilidad_visita`. Llámala en cuanto elija el horario, sin preguntarle antes si confirma: la "
                    "primera llamada no agenda, te pide preguntarle una sola vez por el inmueble, el día y la hora (usa la `etiqueta`). El servidor rechaza un horario que no ofreció y deja la visita en la agenda del "
                    "asesor; repetirla no la duplica. La confirmación con la dirección la agrega el servidor: no la inventes."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "indice": {
                            "type": "integer",
                            "description": "El número del inmueble en la lista que ve el cliente.",
                        },
                        "perdida": _PERDIDA,
                        "horario": _NUMERO_HORARIO,
                    },
                    "required": ["horario"],
                },
                handler=agendar,
                side_effects=True,
                simular=_simular_y_respaldar(RESPALDA_AGENDADA, RESPALDA_DISPONIBILIDAD),
                resumen_de_auditoria=_sin_direccion,
                sensible=True,  # el cliente confirma inmueble, día y hora antes de que corra
                ya_preguntada=pregunta_visita.por_agendar,
                pregunta=eleccion_visita.AGENDAR,
                side_effect="write",
                always_available=False,
            ),
            MCPTool(
                name=TOOL_REPROGRAMAR,
                description=(
                    "Mueve una visita del cliente a otro de los horarios que le ofreciste con `inmo_disponibilidad_visita` "
                    "(llamada con `visita`). Solo ve las visitas del propio cliente. Llámala en cuanto elija, sin "
                    "preguntarle antes si confirma: la primera llamada no la mueve, te pide preguntarle el nuevo día y hora."
                ),
                parameters={
                    "type": "object",
                    "properties": {"visita": _NUMERO_VISITA, "horario": _NUMERO_HORARIO},
                    "required": ["horario"],
                },
                handler=reprogramar,
                side_effects=True,
                simular=_simular_y_respaldar(RESPALDA_REAGENDADA, RESPALDA_DISPONIBILIDAD),
                sensible=True,
                ya_preguntada=pregunta_visita.por_reprogramar,
                pregunta=eleccion_visita.REPROGRAMAR,
                side_effect="write",
                always_available=False,
            ),
            MCPTool(
                name=TOOL_CANCELAR,
                description=(
                    "Cancela una visita del cliente y libera la agenda del asesor. Solo ve las visitas del propio cliente. "
                    "Si tiene varias, aclara cuál. Llámala sin preguntarle antes si confirma: la primera llamada no cancela, te pide "
                    "preguntarle."
                ),
                parameters={"type": "object", "properties": {"visita": _NUMERO_VISITA}},
                handler=cancelar,
                side_effects=True,
                simular=_simular_y_respaldar(RESPALDA_CANCELADA),
                sensible=True,
                # Libera una cita del asesor y avisa: no se puede deshacer desde el chat (ADR-0207 §2).
                side_effect="irreversible",
                always_available=False,
            ),
            MCPTool(
                name=TOOL_ENCUESTA,
                description=(
                    "Registra lo que el cliente contestó de la encuesta que le mandamos después de visitar un inmueble: la "
                    "calificación de 1 a 5 y/o si el inmueble le interesa. Úsala SOLO cuando el cliente responde esa encuesta. "
                    "Manda solo lo que dijo: si dio un número pero no dijo si le interesa, pregúntaselo una vez, sin insistir. El "
                    "servidor sabe de qué visita es y agrega el cierre; no inventes datos ni prometas nada a nombre del asesor."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "calificacion": {
                            "type": "integer",
                            "description": "La calificación que dio el cliente, de 1 (muy mala) a 5 (excelente).",
                        },
                        "interesa": {
                            "type": "boolean",
                            "description": "true si el cliente dijo que el inmueble le interesa; false si dijo que no.",
                        },
                    },
                },
                handler=encuesta,
                side_effects=True,
                simular=simular,
                side_effect="write",
                always_available=False,
            ),
        ]
