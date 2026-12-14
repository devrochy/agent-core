## ADR-0155: enmienda de lo obligatorio aceptada y corregida (2026-12-11)

- El dueño aceptó la enmienda: «Publicar» se desactiva en el panel por lo obligatorio (el agente ofrece pago en
  línea y el negocio ya no lo tiene encendido); el backend no rechaza `publish`.
- Corrige agent-core#1069: no hay campo `bloqueante` en la API (el cobro en línea es un tipo de pago desde
  ADR-0220, no un requisito). Solo documentación: sin código ni migraciones.
