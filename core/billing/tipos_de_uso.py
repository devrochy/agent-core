"""Qué filas de `usage_ledger` son turnos y cuáles cuentan como gasto del negocio.

- `embedding` (ingesta del conocimiento, ADR-0145 §3) y `generacion` (datos de prueba, ADR-0146) son
  gasto pero no turnos.
- `eval` (gate de pass^k de una release candidata, HU-AOS-21, adenda de ADR-0117) no es turno ni
  gasto del negocio: lo paga la plataforma y tiene su propio tope. Toda lectura de gasto del negocio
  (cuota de costo, costos, tablero, consola, data por agente) lo excluye.
- `ayuda` (chat de ayuda de la plataforma, HU-AYU-04, ADR-0240 §7): tampoco es turno ni gasto del negocio. Lo paga la
  plataforma, con su propio tope, y su fila se escribe con 0 créditos.
- `agent_run` (operación A2A de un agente sobre otro, HU-AOS-18, adenda de ADR-0116) es gasto del
  negocio y actividad del agente destino, pero no es un turno: el turno que la originó ya cuenta.
- `prueba_agente` (pruebas del agente por el dueño, HU-AOS-100, ADR-0212 §4): juez, arreglo y turnos
  consolidados de una corrida. No es turno ni actividad del agente, pero SÍ cuenta como gasto del negocio:
  `medir_creditos` lo suma al cubo del playground, que da 300 créditos gratis por ciclo y cobra el resto.
- `vision` (foto de catálogo, HU-BILL-16, ADR-0194; foto de WhatsApp), `stt` (nota de voz de
  WhatsApp) y `tts` (respuesta por voz de pack-voice, ADR-0208 §11) son gasto con créditos reales,
  pero no turno: el turno que las acompaña ya cuenta.

Toda lectura del gasto del negocio excluye `A_CARGO_DE_LA_PLATAFORMA`; no se compara el texto en cada archivo.

Dos listas más porque son dos preguntas: `NO_SON_TURNOS` para contar turnos y `NO_ES_ACTIVIDAD` para la
actividad y el gasto por agente o por conversación (Mi agente y su data, rankings de costo).
"""

from __future__ import annotations

EVAL = "eval"
AYUDA = "ayuda"
A_CARGO_DE_LA_PLATAFORMA: tuple[str, ...] = (EVAL, AYUDA)
NO_ES_ACTIVIDAD: tuple[str, ...] = ("embedding", "generacion", "prueba_agente", *A_CARGO_DE_LA_PLATAFORMA)
NO_SON_TURNOS: tuple[str, ...] = (*NO_ES_ACTIVIDAD, "agent_run", "vision", "stt", "tts")
PRUEBA_AGENTE = "prueba_agente"
