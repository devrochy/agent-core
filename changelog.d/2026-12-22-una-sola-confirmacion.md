## Una sola confirmación (2026-12-22)

### Cambiado
- **Confirmaciones:** un «sí» que contesta directo el resumen del sistema ya confirma el pedido, la cita o la promesa; antes se pedía escribir «Sí, confirmo» y el resumen se repetía (adenda 2026-12-22 de ADR-0113). Si el resumen pide aceptar términos, se sigue exigiendo la frase explícita.
- **Inmobiliaria:** al agendar, mover o cancelar una visita, el agente ya no pregunta por su cuenta antes de la confirmación del sistema.
- Despliegue: sin migraciones. Correr `agent-core db sync-packs`.
