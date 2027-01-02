## Cancelar una cita pide un solo «sí» (2027-01-01)

- Si el agente pregunta «¿Confirmas que cancelo tu cita…?» sin haber llamado la acción, el sistema se lo avisa en ese mismo turno para que la deje esperando al cliente. Con el primer «sí» la cita se cancela; antes había que confirmarla dos veces.
- El aviso solo deja la acción pendiente: nunca la ejecuta. Lo irreversible lo sigue confirmando el sistema (adenda 2027-01-01 de ADR-0050). Campo nuevo y opcional `MCPTool.pregunta_propia`, que declara solo `cancel_calendar_event`.
