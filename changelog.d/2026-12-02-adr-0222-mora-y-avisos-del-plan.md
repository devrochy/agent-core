## ADR-0222 (propuesto): mora del plan de la plataforma y avisos de cobro escalonados

- Propone un tope de días de mora configurable (`BILLING_DIAS_GRACIA`, 0–27, 0 = comportamiento actual) antes de bloquear a un negocio por falta de pago, un estado de cobro derivado (`al_dia`, `por_vencer`, `en_mora`, `bloqueado_por_pago`) y avisos escalonados (antes, el día, durante la mora y al bloquear) en el centro de notificaciones, el push y el correo.
- Enmienda ADR-0045 §3, ADR-0123 (consecuencias) y ADR-0167 §10. Solo texto: no hay código ni cambios de comportamiento. Pendiente de la firma del dueño.
