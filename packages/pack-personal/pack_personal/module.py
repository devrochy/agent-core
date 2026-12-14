"""Módulo del pack del asistente personal (ADR-0227).

`tipo = "especialidad"`: declara el tipo de agente `personal` (`tipo_de_agente.json`) y compone por id la agenda
(`pack_calendar`) y el conocimiento (`pack_knowledge`) sin importar de ellos (invariante 5).

HU-PERS-05 trae solo el pack, el tipo, el playbook y un procedimiento de conversación. Los recordatorios (tabla con
RLS, tools y la acción del procedimiento) llegan con HU-PERS-06. Sin tablas ni tools todavía, `requires_config = False`:
sin eso el pack quedaría `detected` y el panel lo marcaría «falta configurar» (mismo criterio que pack_invoicing).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from core.mcp.types import BaseModule

if TYPE_CHECKING:
    from core.mcp.host import MCPHost

PLUGIN_ID = "pack_personal"


class PersonalModule(BaseModule):
    tipo = "especialidad"
    id = PLUGIN_ID
    name = "Asistente personal"
    version = "0.1.0"
    description = "Un asistente para una sola persona: su agenda, su conocimiento y sus recordatorios de pago"
    display_name = "Asistente personal"
    category = "Personal"
    min_plan = "free"
    action_summary: ClassVar[list[str]] = ["Anotar recordatorios de pago propios"]
    setup_guide = "Crea un Asistente personal desde el asistente de creación de agentes y conéctalo a una conexión restringida."
    requires_config = False
    config_schema = None
    declared_skills: ClassVar[list[type]] = []

    def on_activate(self, host: MCPHost) -> None:
        # Sin tools ni handlers todavía: los recordatorios llegan con HU-PERS-06.
        return None
