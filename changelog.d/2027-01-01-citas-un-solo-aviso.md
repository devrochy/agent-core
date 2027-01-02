## Las citas se avisan una sola vez (2027-01-01)

- **Mover o cancelar una cita en el chat se avisa una sola vez.** El cliente recibía el aviso automático como mensaje aparte
  y otra vez en la respuesta del agente (al mover, tres veces). Ahora va dentro de la respuesta, también cuando el negocio
  escribió su propio texto. Si la cita es de otra conversación, o el cambio se hace desde el panel, el mensaje sale como antes.
- El aviso llega aunque el turno termine en un asesor, sin presupuesto o pidiendo confirmar otra acción
  (`_aviso_obligatorio` en el resultado de la tool).
- Al agendar, el agente ya no repite la cita en un renglón suelto debajo de la confirmación.
- **Un negocio sin correo conectado ya no le habla al cliente de «un problema de conexión».** La agenda le informa al agente
  que ese negocio no envía correos.
- El aviso de una cita cancelada usa la zona horaria de su agenda.
