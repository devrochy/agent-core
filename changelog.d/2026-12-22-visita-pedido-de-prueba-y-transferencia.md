## Visita, pedido de prueba y transferencia: fallos vistos con IA real (2026-12-22)

### Corregido
- **Inmobiliaria:** ofrecer horarios y agendar una visita ya no se bloquea ni se escala por el control de citas de Agenda: el resultado de la visita declara qué respalda (`RESPALDA_AGENDA`, en `core/scheduling`).
- **Inmobiliaria:** si el lugar no se puede ubicar, el agente pide el barrio una sola vez y después busca con lo demás que pidió el cliente. En «Probar», las visitas ofrecen horarios de ejemplo.
- **Ventas, en «Probar»:** el pedido se puede confirmar. El resumen de la confirmación se leía de la base y la cotización de prueba vive en el sandbox; con clientes reales no pasaba.
- **Suscripciones:** cuando el cliente paga por transferencia, el agente recibe la instrucción de no anunciar ni pedir un link de pago.
- Despliegue: sin migraciones. Correr `agent-core db sync-packs`.
