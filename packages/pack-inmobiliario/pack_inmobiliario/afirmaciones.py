"""Afirmaciones de la vertical para el verificador del core (ADR-0119, HU-INMO-17).

Los MONTOS no se declaran aquí: el verificador los compara solo con los que devolvió una tool bajo las claves de `MONEY_KEYS`, y
`inmo_ver_ficha` los entrega así (`precio`, `monto`). Un precio que ninguna acción del turno devolvió falla y se aplica
`guardrail_fail_action`; no hay guardrail heurístico propio de la vertical.

Lo que declara el pack son afirmaciones de cierre sobre la ficha y las visitas:

- `ficha_enviada`: «te envío la ficha», «te mandé las fotos». Solo es verdad si `inmo_ver_ficha` terminó bien en este turno.
- `link_inmueble`: «te paso el link del mapa». La ficha no entrega ningún link (con la dirección reservada, un mapa la
  revelaría), así que ninguna tool la respalda y la frase siempre falla. Un link que inventa el modelo tampoco se envía: el
  verificador quita las URLs sin respaldo.

- `visita_agendada`, `visita_reprogramada` y `visita_cancelada`: «tu visita quedó agendada». Solo es verdad si la acción
  de visitas terminó bien en este turno. Siempre nombran la visita: la conexión puede tener también un agente de citas,
  que habla de «tu cita» y responde por sus propias acciones.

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

# Solo «quedó»: «tu visita está agendada para el sábado» recuerda una que ya existía y no necesita una acción en este turno.
_QUEDO = r"qued(?:[oó]|a)\s+(?:ya\s+)?"
_LA_VISITA = r"(?:tu|la|su|esa)\s+visita"


def _visita(participio: str, verbo: str) -> re.Pattern[str]:
    """«Tu visita (…) quedó <participio>», «quedó <participio> tu visita» o «<verbo> tu visita», en la misma oración."""
    return re.compile(
        rf"\b{_LA_VISITA}\b[^.!?\n]{{0,60}}?\b{_QUEDO}(?:{participio})\w*|"
        rf"\b{_QUEDO}(?:{participio})\w*\s+{_LA_VISITA}\b|"
        rf"\b(?:{verbo})\s+{_LA_VISITA}\b",
        re.IGNORECASE,
    )


_VISITAS = {
    "visita_agendada": (_visita("agendad|programad", r"agend[eé]|program[eé]"), "inmo_agendar_visita"),
    "visita_reprogramada": (_visita("reprogramad|reagendad|movid", r"reprogram[eé]|reagend[eé]|mov[ií]"), "inmo_reprogramar_visita"),
    "visita_cancelada": (_visita("cancelad|anulad", r"cancel[eé]|anul[eé]"), "inmo_cancelar_visita"),
}
# «Tu visita quedó agendada para el sábado» también es verdad después de moverla.
_RESPALDO_DE_AGENDADA = frozenset({"inmo_agendar_visita", "inmo_reprogramar_visita"})


async def afirmaciones() -> list[Afirmacion]:
    return [
        Afirmacion(label="ficha_enviada", patron=_FICHA, tools=frozenset({TOOL_FICHA})),
        Afirmacion(label="link_inmueble", patron=_LINK),
        *(
            Afirmacion(
                label=label,
                patron=patron,
                tools=_RESPALDO_DE_AGENDADA if label == "visita_agendada" else frozenset({tool}),
            )
            for label, (patron, tool) in _VISITAS.items()
        ),
    ]
