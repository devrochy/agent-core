## Chat web: el `visitor_id` del GET viaja en un encabezado (2026-12-02)

- `GET /public/web-chat/{key}/messages` lee el `visitor_id` del encabezado `X-Visitor-Id`, para que no quede en los logs
  de acceso del backend, del proxy de la landing ni de Cloudflare. El query `visitor_id` sigue aceptándose como
  respaldo mientras la landing se actualiza; si vienen los dos, gana el encabezado.
