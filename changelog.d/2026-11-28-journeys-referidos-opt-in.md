## Journeys: binding de referidos opcional por negocio (2026-11-28)

- HU-REF-14 (SPEC-55). `evals/journeys.py` sigue sin llevar `registrar_codigo_de_referido` en el agente de la corrida,
  salvo que el `negocio.json` del set declare `"referidos": true` (junto con `"vendedor": true`): así se prueba el
  playbook de solvershub (`solvershub-comercial`) sin cambiar el prompt ni las grabaciones de los demás sets. En el canal
  `test` la tool responde `no_disponible` (no escribe atribuciones). Sin cambio de producto ni de migraciones.
