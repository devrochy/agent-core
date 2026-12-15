## HU-PERS-09: el asistente personal solo vive en conexiones restringidas (agent-core#1110, ADR-0228 §9)

- El build de la release falla con `personal_en_conexion_publica` si una conexión pública tiene un agente de tipo
  `personal` habilitado (por defecto o destino de ruteo). Con la conexión restringida el build pasa; un asistente
  personal deshabilitado no bloquea.
- `PUT /admin/connections/{id}/access` rechaza (409 `personal_en_conexion_publica`) pasar a `publico` una conexión que
  tiene un asistente personal habilitado; el mensaje dice qué hacer.
- `POST` y `PATCH /admin/connections/{id}/agents` rechazan agregar o habilitar un asistente personal en una conexión
  pública (mismo 409). Quitarlo o deshabilitarlo sigue funcionando.
- Promover, volver atrás (rollback) y lanzar un canary rechazan una release que lleva un asistente personal si la
  conexión es pública; el `PUT` a `publico` también mira la release activa y el canary (cada turno corre sobre la
  release congelada, no sobre las instancias) y bloquea la fila de la conexión para no cruzarse con un alta.
- Clonar instancias hacia una conexión pública omite al asistente personal, y este nunca es el especialista por defecto
  del negocio (heredado por las conexiones nuevas, que nacen públicas).
- Regla en `core/agents/personal.py`. Sin migración ni cambios en `packages/contracts`.
- El asistente de creación del panel y de la APK y el aviso del Centro de pruebas van en PRs aparte.
- Con esto se puede desplegar HU-PERS-05: ya no se puede publicar el tipo en una conexión pública.
