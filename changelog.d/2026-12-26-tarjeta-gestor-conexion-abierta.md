## Tarjeta del cliente en la app del gestor: fotos y conexión abierta (2026-12-26)

- La tarjeta del cliente (`GET …/clientes/{id}/tarjeta`) vuelve a traer la foto y el documento. Se leían después de
  cerrar la sesión, sin negocio, y salían siempre vacíos.
- Esa lectura dejaba además una transacción abierta en Postgres hasta que pasaba el recolector de Python. Era la causa
  del cuelgue intermitente de `test_la_migracion_0096_sube_y_baja` en el CI: el `CREATE INDEX CONCURRENTLY` de la 0108
  esperaba a esa transacción.
