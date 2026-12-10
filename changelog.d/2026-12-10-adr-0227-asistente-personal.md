## ADR-0227: asistente personal como tipo de agente con su propio pack

- **Solo documentación, sin código.** Aceptado por el dueño el 2026-12-10: un tipo de agente `personal` («Asistente personal») declarado por un pack nuevo y delgado, `pack_personal`, que aporta los recordatorios de pago propios y compone por id la agenda (`pack_calendar`) y el conocimiento (`pack_knowledge`). No se reintroduce el General y el Coordinador no cambia.
- Enmienda ADR-0207 §1 (cuántos tipos hay y quién los declara). Cuenta como un agente más en el cupo del plan; vive dentro de un negocio existente.
- Queda fuera, para un ADR aparte, cómo se reconoce a la persona en un canal (conexión con acceso restringido a contactos autorizados).
