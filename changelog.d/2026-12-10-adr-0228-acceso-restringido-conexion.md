## ADR-0228: acceso restringido a una conexión (contactos autorizados)

- **Solo documentación, sin código.** Aceptado por el dueño el 2026-12-10: una conexión puede ser `publico` (como hoy) o `restringido`; en la restringida solo escriben los contactos autorizados de esa conexión (tabla `connection_authorized_contacts`). Quien no está autorizado se descarta en silencio antes de crear cliente, gastar cuota o llamar a un modelo.
- Primera versión solo para WhatsApp y Telegram (sin chat web). En Telegram el contacto se vincula con un código de un solo uso. Los contactos autorizados sí cuentan en la cuota de clientes.
- Enmienda ADR-0205 §7 y §9 (sin lead base ni aviso de lead nuevo en conexiones restringidas). Resuelve el punto «Qué no decide» de ADR-0227: el tipo `personal` solo se publica en conexiones restringidas.
