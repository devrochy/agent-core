## Fotos de producto livianas: backend (2026-12-23)

- HU-CRM-30, adenda 2026-12-23 del ADR-0085. Al subir una foto de producto se guardan versiones WebP de 320 y 1080 px,
  sin metadatos. `GET /api/v1/pack/commerce/products` las entrega en `image_url_mini` e `image_url_grande`; la que falte
  trae la misma URL que `image_url`. Su URL cambia una vez al día, así el navegador las reutiliza.
- Una imagen que no se puede leer o que pasa de 50 megapíxeles se rechaza al subirla, con el motivo.
- Fotos anteriores: `agent-core tenant fotos-livianas <slug>|--todos` informa lo que falta y `--aplicar` lo crea. Hay
  que correrlo una vez por ambiente después de desplegar.
- Pillow pasa a ser dependencia directa (`>=11.3`).
