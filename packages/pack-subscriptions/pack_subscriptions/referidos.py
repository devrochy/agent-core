"""Tool `registrar_codigo_de_referido` (SPEC-55, HU-REF-06, ADR-0214 §4).

Plomería de despacho: el cliente y la conversación salen de `ToolContext` (el modelo solo pasa el código) y toda la
decisión (programa encendido, tenant vendedor, límites, que el código esté LITERAL en un mensaje del cliente, que
exista, que no tenga ya un negocio) la toma `core.referrals.atribucion`. La respuesta es siempre uno de cinco
valores neutros: nunca dice quién es el referidor.
"""

from __future__ import annotations

from typing import Any, ClassVar

from core.mcp.types import BaseSkill, MCPTool, ToolContext
from core.provisioning.vendedores import es_vendedor
from core.referrals import atribucion
from core.referrals.acciones import TOOL_REGISTRAR_CODIGO
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id
from core.shared.test_mode import is_test_channel

log = get_logger(__name__)


async def _solo_en_el_vendedor(_connection_types: set[str]) -> bool:
    """Predicado de oferta, reevaluado en cada turno y al ejecutar: un negocio que no es vendedor nunca la ve."""
    tenant_id = get_current_tenant_id()
    return tenant_id is not None and await es_vendedor(tenant_id)


async def simular_registrar(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    """Prueba del panel: no se toca `referral_attributions`; se responde como si el programa estuviera apagado."""
    return {"resultado": atribucion.NO_DISPONIBLE, "simulado": True}


class ReferidosSkill(BaseSkill):
    name = "referidos"
    description = "Registra el código de referido que escribió el prospecto."
    keywords: ClassVar[list[str]] = []

    def get_tools(self) -> list[MCPTool]:
        return [
            MCPTool(
                name=TOOL_REGISTRAR_CODIGO,
                description=(
                    "Registra el código de referido que el cliente escribió en el chat: 8 caracteres, letras y números "
                    "sin 0, O, 1, I ni L. Si su primer mensaje trae un código así, llámala en ese mismo turno y sigue "
                    "con lo que pidió. Si no trae uno, pregúntale UNA sola vez «¿alguien te recomendó?» cuando pase a "
                    "contratar un plan, y llámala solo si responde con un código; si dice que no, sigue sin insistir. "
                    "Nunca inventes, completes ni sugieras un código, y no condiciones la venta a tenerlo. Responde "
                    "registrado, ya_registrado, invalido, no_disponible o limite: si no quedó registrado di solo «no "
                    "pude registrarlo»; nunca digas quién lo recomendó ni si el código existe."
                ),
                parameters={
                    "type": "object",
                    "properties": {"codigo": {"type": "string", "description": "El código tal cual lo escribió el cliente."}},
                    "required": ["codigo"],
                },
                handler=self.registrar,
                side_effects=True,
                simular=simular_registrar,
                connection_predicate=_solo_en_el_vendedor,
                always_available=True,
                side_effect="write",
            )
        ]

    async def registrar(self, arguments: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        vendedor = get_current_tenant_id()
        if vendedor is None or is_test_channel(ctx.channel):  # evals y journeys del canal `test` no escriben
            return {"resultado": atribucion.NO_DISPONIBLE}
        resultado = await atribucion.registrar_atribucion(
            vendedor=vendedor,
            customer_id=ctx.customer_id,
            conversation_id=ctx.conversation_id,
            codigo=arguments.get("codigo"),
        )
        return {"resultado": resultado}
