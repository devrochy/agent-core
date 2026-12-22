## Asistente personal: aviso del recordatorio a su hora (HU-PERS-07)

- Cada recordatorio puede tener hora (8:00 si no se dice). Un cron cada 15 minutos avisa una vez por ocurrencia y avanza los recurrentes.
- El aviso sale solo por la conexión restringida del asistente, a un contacto autorizado, también por Telegram y QR (ADR-0233). Sin destino válido queda el motivo en la auditoría.
- El aviso previo es menor que la repetición (semanal hasta 6 días, mensual hasta 27). `pack_personal` 0.4.0, migración `pack_personal_0002`.
