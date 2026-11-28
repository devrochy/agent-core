## Referidos: nacimiento y calificación (2026-11-28)

- HU-REF-07 (SPEC-55, ADR-0214 §5 y §8). `core/referrals/consumidores.py`: `on_negocio_completado` da a luz la fila
  `referrals` (`atribuido`, bajo el scope del referidor) con la atribución vigente del cliente o el código del alta
  manual; `on_plan_payment_applied` evalúa la calificación (sale en una consulta si el negocio no es referido);
  `evaluar_calificacion` es idempotente: con el primer pago de plan aprobado, de un proveedor que califica y con
  monto mayor que cero, pasa a `en_espera` congelando plan, recompensas, espera, versión y `libera_en`, avisa al
  referidor (`referido_calificado`, categoría `cobros`, sin el nombre del negocio) y audita. El antiabuso (mismo dueño,
  mismo correo, huellas `tel:`/`doc:`) rechaza con un motivo público genérico. Un plan sin recompensa queda
  `rechazado`; el programa apagado, Free y el pago manual del master dejan la fila `atribuido`.
- Los dos handlers se registran en `ensure_core_handlers`. Nueva entidad de notificación `referido`.
- Sin cron de liberación ni abonos (HU-REF-08) ni reversa (HU-REF-09). El programa sigue apagado por defecto.
