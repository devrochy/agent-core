## Agentes: cada uno responde por lo suyo, y arreglos de la corrida de creación

- **Varios agentes en una conexión:** los controles y referencias que rigen un turno son los de las habilidades del agente que atiende, no los de toda la conexión. Cobranza ya no frena respuestas de Suscripciones ni del Asistente personal. Las afirmaciones de cierre siguen rigiendo para todos, y Agenda declara las suyas: ningún agente dice «tu cita quedó agendada» sin haberla agendado.
- **Reparto del primer mensaje:** frases naturales llegan al agente que declara ese trabajo (adenda de ADR-0138). `pack_calendar` 2.10.1 suma ejemplos a «Agendar una cita».
- **Pruebas de borradores:** cada borrador tiene su cliente de prueba; una prueba abierta ya no da error 500 en las demás.
- **Pedidos contra entrega:** nacen `pendiente` y quedan `pagado` al entregar; no llevan link de pago (adenda de ADR-0221).
- **Suscripciones:** solo ofrece transferencia si el negocio la recibe (o si no tiene ninguna forma configurada), y el mensaje lleva las cuentas elegidas para ese agente.
- **Inmobiliaria:** sin asesores registrados, las visitas van a la agenda principal. El verificador comprueba «tu visita quedó agendada, reprogramada o cancelada».
- **Editor:** la descripción de un superpoder ya no muestra instrucciones para la IA.
- Despliegue: sin migraciones. Correr `agent-core db sync-packs`; Agenda toma los ejemplos nuevos al volver a publicar.
