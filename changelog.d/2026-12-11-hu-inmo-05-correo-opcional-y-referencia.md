## HU-INMO-05 · Agenda con referencia y correo opcional (ADR-0158)

- **Agenda (HU-INMO-05, ADR-0158):** el tipo de cita tiene `correo_obligatorio` (por defecto sí): con `false` el asistente agenda sin correo y no sale el correo de la cita. La cita guarda una `referencia` opaca `<pack>:<ref>`. `appointment.confirmed` lleva `origen` y `referencia_cita`, y no se manda un segundo aviso de texto si el origen es el asistente. Migración `0007` de pack-calendar.
