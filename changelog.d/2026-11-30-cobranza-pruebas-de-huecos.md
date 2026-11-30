## Cobranza: pruebas de los huecos del panel y los crons (HU-COB-06, SPEC-56, 2026-11-30)

- **Cobranza (HU-COB-06):** 4 archivos de integración cubren lo que no tenía prueba: caja (ajuste, apertura, cierre idempotente), inyecciones, liquidaciones por período, préstamo → pago → abono → cuota contra la caja, gastos (aprobar una sola vez), notas, promesas, cambios de cliente con aprobación, permisos del gestor desde el panel, y los crons `marcar_mora` y `cierre_diario` sobre préstamos reales. Sin cambios de código de producto.
