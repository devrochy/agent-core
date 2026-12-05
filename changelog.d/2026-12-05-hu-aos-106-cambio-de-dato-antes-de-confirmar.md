## HU-AOS-106: cambiar un dato antes de confirmar con cualquier modelo (ADR-0226)

- El error `argumento_ligado` del motor ahora nombra `actualizar_tarea` para guardar un cambio pedido por el cliente. `contratar_plan` 2.5.0 (`pack_subscriptions` 0.15.0): la etapa `confirmar` indica el comando y pide `sub_inscribir` en el mismo turno, y `claims` frena «inscripción quedó confirmada» sin `subscription_id`. Solo texto, sin cambios en el motor. Pendiente la medición de Avanzado en el gate.
