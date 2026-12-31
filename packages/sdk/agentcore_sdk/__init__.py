"""SDK de packs de agent-core (ADR-0238): lo único que un pack importa de la plataforma.

No importa `core`, ni packs, ni canales. Para escribir un pack:

    from agentcore_sdk import BaseModule, BaseSkill, MCPTool, ToolContext, plataforma

- `plataforma`: sesión, negocio, zona horaria, eventos y tareas; la cumple el core.
- `tareas.tarea_programada` y `pack.json` (`manifiesto`): tareas programadas.
- `avisos`: avisos por evento.
- `pruebas`: la plataforma de mentira para las pruebas del pack.
"""

from __future__ import annotations

from agentcore_sdk import plataforma
from agentcore_sdk.avisos import AvisoDeclarado
from agentcore_sdk.herramientas import BaseSkill, DatoDeResumen, MCPTool, Sandbox, ToolContext
from agentcore_sdk.modulo import BaseModule, BasePluginConfig, Host
from agentcore_sdk.tareas import tarea_programada

__version__ = "0.1.0"

__all__ = [
    "AvisoDeclarado",
    "BaseModule",
    "BasePluginConfig",
    "BaseSkill",
    "DatoDeResumen",
    "Host",
    "MCPTool",
    "Sandbox",
    "ToolContext",
    "plataforma",
    "tarea_programada",
]
