## Alerta cuando falta el SMTP de sistema en producción (2026-12-14)

- En producción (también test), si faltan `SYSTEM_SMTP_HOST` o `SYSTEM_SMTP_FROM` la API lo avisa al arrancar y cada vez que un correo de sistema no se envía: `send_alert_once` crítico (Slack + log de error), una vez al día. Antes solo quedaba un `warning` y la recuperación de contraseña respondía 202 como si hubiera funcionado.
- Si el SMTP rechaza el correo de recuperación de contraseña, además del log `password_reset_email_failed` se envía una alerta crítica (máximo una por hora).
- No cambia el contrato de la API: `forgot-password` sigue respondiendo 202 sin revelar si la cuenta existe.
