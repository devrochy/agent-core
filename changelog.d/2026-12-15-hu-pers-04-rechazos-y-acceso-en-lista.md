## Rechazos recientes y `acceso` en las conexiones (HU-PERS-04 backend, agent-core#1115, ADR-0228)

- `GET /admin/connections/{id}/access/rejections?limit=` devuelve los últimos remitentes rechazados de la conexión (canal, remitente y hora, nunca el contenido), del más reciente al más antiguo (tope 50, por defecto 20; solo los últimos 30 días). Sale de `audit_log` y solo del negocio y la conexión pedidos: como el remitente no recibe respuesta, es la única pista de un número mal escrito.
- `GET /admin/connections` trae `acceso` (`publico` o `restringido`) en cada conexión; el panel y la APK lo usan para la pestaña «Acceso». Las conexiones de Meta devuelven `null`.
- El paso «publicar» del asistente de creación (`GET /admin/agents/{id}/publish-targets`) trae el `acceso` de cada destino, y publicar un asistente personal en una conexión pública se rechaza antes de escribir nada, con el motivo por campo (422 `invalid_connections`) y no con un 409 a mitad de la publicación.
- Sin migración.
