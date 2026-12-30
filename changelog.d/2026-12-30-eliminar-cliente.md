## Eliminar un cliente desde el panel (2026-12-30)

- ADR-0236. `DELETE /api/v1/admin/leads/{id}`: borrado lógico del cliente con su lead, sus conversaciones y sus
  escalaciones. Solo propietario o plataforma. Responde 409 `cliente_con_datos_activos` si hay una suscripción sin
  cancelar, un cliente de cartera, una cita por venir, un pedido sin entregar o una oportunidad abierta.
- Las listas y conteos de conversaciones y escalaciones ya no incluyen las borradas, y el agente, los envíos a segmentos
  y los mensajes en cola no le escriben a un cliente eliminado.
