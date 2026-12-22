"""Módulo del pack del asistente personal (ADR-0227).

`tipo = "especialidad"`: declara el tipo de agente `personal` (`tipo_de_agente.json`) y compone por id la agenda
(`pack_calendar`) y el conocimiento (`pack_knowledge`) sin importar de ellos (invariante 5).

HU-PERS-05 trajo el pack, el tipo y el playbook; HU-PERS-06 le suma los recordatorios de pago propios (tabla con RLS
`pack_personal_recordatorios`, cuatro tools `pers_*` y los procedimientos que confirman antes de anotar o cambiar).
`requires_config = False`: el pack no tiene configuración y sin eso quedaría `detected` («falta configurar» en el panel).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

import pack_personal.jobs  # noqa: F401  # registra el @register_cron (HU-PERS-07)
from core.gateway.aviso_registry import AvisoDeclarado
from core.mcp.types import BaseModule
from pack_personal import procedimientos
from pack_personal.aviso import AVISOS, PersonalConfig
from pack_personal.skills import PersonalSkill

if TYPE_CHECKING:
    from core.mcp.host import MCPHost

PLUGIN_ID = "pack_personal"


class PersonalModule(BaseModule):
    tipo = "especialidad"
    grupos_de_acciones: ClassVar[dict[str, str]] = {
        "pers_crear_recordatorio": "recordatorios",
        "pers_listar_recordatorios": "recordatorios",
        "pers_cambiar_recordatorio": "recordatorios",
        "pers_cancelar_recordatorio": "recordatorios",
    }
    grupos_de_procedimientos: ClassVar[dict[str, str]] = {
        "pack_personal.crear_recordatorio": "recordatorios",
        "pack_personal.cambiar_recordatorio": "recordatorios",
        "pack_personal.cancelar_recordatorio": "recordatorios",
    }
    etiquetas_de_grupos_de_procedimientos: ClassVar[dict[str, str]] = {"recordatorios": "Recordatorios de pago"}
    id = PLUGIN_ID
    name = "Asistente personal"
    version = "0.4.0"  # 0.4: aviso a su hora (HU-PERS-07). 0.3.4: busca en los documentos aunque antes haya dicho que no. 0.3.3: tampoco al elegir. 0.3.2: cambiar no repite el monto antes de la confirmación. 0.3.1: el slot lleva el uuid, no el título. 0.3: cancelar es un procedimiento con confirmación. 0.2: recordatorios de pago propios (HU-PERS-06). 0.1: pack y tipo (HU-PERS-05)
    description = "Un asistente para una sola persona: su agenda, su conocimiento y sus recordatorios de pago"
    display_name = "Asistente personal"
    category = "Personal"
    min_plan = "free"
    action_summary: ClassVar[list[str]] = ["Anotar recordatorios de pago propios"]
    setup_guide = "Crea un Asistente personal desde el asistente de creación de agentes y conéctalo a una conexión restringida."
    requires_config = False  # todos los campos tienen valor por defecto
    config_schema = PersonalConfig
    declared_avisos: ClassVar[list[AvisoDeclarado]] = AVISOS  # ADR-0157, ADR-0233
    declared_skills: ClassVar[list[type]] = [PersonalSkill]

    def on_activate(self, host: MCPHost) -> None:
        host.register_skill(PersonalSkill())
        procedimientos.registrar(host, PLUGIN_ID)
