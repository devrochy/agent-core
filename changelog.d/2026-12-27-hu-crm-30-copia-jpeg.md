
## Copia JPEG de las fotos WebP y GIF para los canales (2026-12-27)

- HU-CRM-30, adenda 2026-12-23 del ADR-0085. Al subir una foto de producto en WebP o GIF se guarda también una copia JPEG
  de hasta 1080 px (`<original>.canal.jpg`), y el agente envía esa copia al cliente. Las fotos JPEG y PNG se envían como
  antes. El panel y la APK no cambian.
- Fotos anteriores: hay que volver a correr `agent-core tenant fotos-livianas --todos --aplicar` una vez por ambiente
  después de desplegar. Mientras no exista la copia, se envía la original y se registra `foto_sin_copia_canal`.
