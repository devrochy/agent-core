## Permisos del gestor de cobranza: lo que faltaba (2027-01-02)

- **El gestor trabaja en la app.** Su cuenta ya no hereda la lectura de Cobranza en el panel; si el dueño quiere dársela, la otorga en Equipo (ADR-0240). Los colaboradores de oficina no cambian.
- En Clientes, cada cuenta ve solo las columnas de los módulos a los que tiene acceso.
- Generar el enlace de pago de una cuota pide el permiso «Registrar pago».
- Al editar un cliente sin el permiso «Ver cartera», la respuesta trae solo lo editado.
- Un cliente eliminado ya no aparece en el estado de cuenta, el detalle de cuota ni las notificaciones, y no recibe visitas ni evidencia en línea. Los cobros hechos sin conexión se reciben igual que antes.
- Cuando un cliente cambia de cartera, lo consulta el gestor de la cartera nueva y deja de verlo el anterior.
- El servidor respeta los interruptores de la cartera «eliminar pagos», «eliminar abonos» y «generar reportes» para la app del gestor.
- Un pago o abono de un préstamo de otra cartera, o de un cliente eliminado, no se elimina desde la app.
