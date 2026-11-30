## Catálogo de proveedores SMTP y seguridad explícita del correo (2026-11-29)

- HU-CONN-29 (SPEC-56, ADR-0217). Nuevo `GET /api/v1/admin/connections/email-providers`: Gmail, Outlook y
  Microsoft 365, Zoho, Yahoo, Hostinger y cPanel, Brevo, SendGrid, Mailgun, Amazon SES, Resend y «Otro», cada uno con
  servidor, puerto, seguridad, qué va en usuario y contraseña, guía con enlaces oficiales y fecha de revisión. Sin
  secretos; lo lee cualquier gestor con permiso de conexiones.
- `email_smtp` suma `security` (`ssl` | `starttls`), obligatoria. Las altas nuevas sin cifrado se rechazan (400
  `email_sin_cifrado`). Las conexiones viejas (solo `use_tls`) siguen enviando: 465 usa SSL, los demás STARTTLS si
  `use_tls` era verdadero; si estaba apagado envían sin cifrar y su ficha (`GET /{id}/credentials`) trae un aviso en
  `avisos`. Editar una conexión vieja sin cifrar obliga a elegir la seguridad. Sin migración.
- Sin cambios en el probar-conexión ni en el respaldo de la plataforma (HU-CONN-30 y 32).
