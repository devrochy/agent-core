## Cobranza ya no elimina clientes ni carteras con préstamos sin pagar (2027-01-01)

- Eliminar un cliente o una cartera con un préstamo vigente responde 409 (`cliente_con_deuda`, `cartera_con_deuda`) y dice qué hacer: registrar los pagos o eliminar las cuotas pendientes. Antes se eliminaba sin avisar y su deuda seguía sumando en los totales, sin ficha desde donde cobrarla. Aplica también al panel clásico.
