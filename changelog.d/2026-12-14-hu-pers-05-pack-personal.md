## HU-PERS-05: `pack_personal` y el tipo de agente «Asistente personal» (agent-core#1108, ADR-0227)

- Pack nuevo y delgado `pack_personal`: declara el tipo `personal` («Asistente personal») con la habilidad obligatoria
  `pack_personal`, `pack_calendar` como opcional y `pack_knowledge` como transversal. Sin tablas ni tools todavía.
- Playbook `personal.md` dentro del pack (una sola persona; no vende ni cobra) y procedimiento por defecto
  `pack_personal.crear_recordatorio` 1.0.0, solo de conversación. HU-PERS-06 le suma la acción en 1.1.0.
- El tipo no capta leads y no lleva reglas de enrutado: ninguna palabra clave manda clientes de una conexión pública a él.
- Registrado en `packages/pack-versions.lock.json`, `packages/catalogo-nombres.lock.json` y `.importlinter`.
- Sin cambios en `packages/contracts`, en el Coordinador ni en el cupo del plan (cuenta como un agente más).
- **No desplegar a ningún ambiente hasta mergear HU-PERS-09**: el tipo aparece en el asistente de creación de todos los
  negocios y aún nada impide publicarlo en una conexión pública (ADR-0228 §9).
