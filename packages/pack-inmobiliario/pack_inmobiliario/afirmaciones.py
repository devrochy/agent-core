"""Afirmaciones de la vertical para el verificador del core (ADR-0119, HU-INMO-17).

Los MONTOS no se declaran aquí: el verificador los compara solo con los que devolvió una tool bajo las claves de `MONEY_KEYS`, y
`inmo_ver_ficha` los entrega así (`precio`, `monto`). Un precio que ninguna acción del turno devolvió falla y se aplica
`guardrail_fail_action`; no hay guardrail heurístico propio de la vertical.

Lo que declara el pack son dos afirmaciones de cierre sobre la ficha:

- `ficha_enviada`: «te envío la ficha», «te mandé las fotos». Solo es verdad si `inmo_ver_ficha` terminó bien en este turno.
- `link_inmueble`: «te paso el link del mapa». La ficha no entrega ningún link (con la dirección reservada, un mapa la
  revelaría), así que solo la respalda que otra tool del turno haya devuelto una URL (`basta_url`). Un link que inventa el modelo
  no se envía: el verificador quita las URLs sin respaldo y esta frase falla.

Atributos del inmueble (área, habitaciones, distancias) y frases prohibidas llegan con HU-INMO-27 (Agent OS, ADR-0156).
"""

from __future__ import annotations

import re

from core.mcp.types import Afirmacion

TOOL_FICHA = "inmo_ver_ficha"

_ENVIO = r"(?:te\s+(?:la\s+|las\s+|los\s+|lo\s+)?(?:acabo\s+de\s+(?:enviar|mandar|compartir)|envi[ée]|mand[ée]|comparti|envío|mando|comparto|paso))"
_FICHA = re.compile(
    rf"\b(?:{_ENVIO}\s+(?:la\s+ficha|las?\s+(?:foto|fotos|im[aá]genes?)|la\s+portada)|"
    r"ya\s+te\s+(?:envi[ée]|mand[ée])\s+(?:la\s+ficha|las?\s+foto|las\s+fotos)|"
    r"aqu[ií]\s+(?:est[áa]|tienes)\s+la\s+ficha)\b",
    re.IGNORECASE,
)
_LINK = re.compile(
    rf"\b{_ENVIO}\s+(?:el|un)\s+(?:mapa\b|(?:link|enlace|pin)\s+(?:del?\s+)?(?:mapa|inmueble|apartamento|casa|apto|local|la\s+ubicaci[óo]n|google\s+maps)\b)",
    re.IGNORECASE,
)


async def afirmaciones() -> list[Afirmacion]:
    return [
        Afirmacion(label="ficha_enviada", patron=_FICHA, tools=frozenset({TOOL_FICHA})),
        Afirmacion(label="link_inmueble", patron=_LINK, basta_url=True),
    ]
