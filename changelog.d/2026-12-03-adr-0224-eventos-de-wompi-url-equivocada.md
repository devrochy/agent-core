## ADR-0224 (propuesto): eventos de Wompi que llegan a la URL equivocada

- Propone que un pago del plan que llegue a `/webhooks/payments/wompi[/{slug}[/{id}]]` (ruta mal puesta en el dashboard de Wompi) se aplique igual, con la firma de la plataforma y sin relajar ninguna verificación, y que se alerte para corregir la URL. Una función común para la ruta de billing y el fallback del pack de pagos; sin migración.
- Enmienda ADR-0123 / R-05. Solo texto: no hay código ni cambios de comportamiento. Pendiente de la firma del dueño.
