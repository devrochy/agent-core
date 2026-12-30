## Una pregunta por los planes llega a Suscripciones desde el primer mensaje (2026-12-29)

- En el primer mensaje, el router mide `margin` contra el mejor candidato de otro agente (adenda 2026-12-29 de ADR-0138). «¿Cuál es la diferencia entre el Plan Esencia y el Plan Equilibrio?» se quedaba en Agenda porque `cambiar_plan` (0,541) y `contratar_plan` (0,513) se frenaban entre sí, aunque los dos son de Suscripciones.
- Un empate elige agente, no procedimiento: la ruta va sin `procedure_id` y no se inicia nada. Si el agente por defecto también declara alguno de los empatados, conserva el turno.
- Cambia quién atiende: «¿cuánto cuesta el plan premium?» y frases parecidas pasan del agente por defecto a Suscripciones. No cambian los umbrales, el contrato ni las conversaciones que ya tienen agente.
