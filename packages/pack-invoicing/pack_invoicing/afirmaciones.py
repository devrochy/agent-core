"""Afirmaciones de cierre de Facturación para el verificador (ADR-0119, ADR-0221 §16).

El agente solo puede decir «te la envié» o «guardé tus datos» si una tool del servidor terminó bien en ESTE turno. Una
entrega que el cron dejó `fallida` no respalda nada: por eso `consultar_factura` no figura entre las tools que respaldan.
"""

from __future__ import annotations

import re

from core.mcp.types import Afirmacion

_ENVIO = re.compile(
    r"\b(?:te\s+(?:la|lo)\s+(?:acabo\s+de\s+(?:enviar|mandar|reenviar)|envi[ée]|mand[ée]|reenvi[ée])|ya\s+te\s+(?:la|lo)\s+(?:envi[ée]|mand[ée]|reenvi[ée])|"
    r"te\s+envi[ée]\s+(?:la|el|tu)\s+(?:factura|comprobante)|aqu[ií]\s+est[áa]\s+tu\s+(?:factura|comprobante)\s+(?:reenviad[oa]|nuev[oa]))\b",
    re.IGNORECASE,
)
_DATOS = re.compile(
    r"\b(?:guard[ée]|registr[ée]|anot[ée])\s+tus\s+datos\s+(?:de\s+)?(?:facturaci[óo]n|fiscales)\b|"
    r"\btus\s+datos\s+(?:de\s+)?(?:facturaci[óo]n|fiscales)\s+(?:quedaron|est[áa]n)\s+(?:guardados|registrados)\b",
    re.IGNORECASE,
)


async def afirmaciones() -> list[Afirmacion]:
    return [
        Afirmacion(label="factura_enviada", patron=_ENVIO, tools=frozenset({"reenviar_factura"})),
        Afirmacion(label="datos_fiscales_guardados", patron=_DATOS, tools=frozenset({"registrar_datos_fiscales_cliente"})),
    ]
